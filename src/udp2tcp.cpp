// wg-tcp-tunnel - udp2tcp.cpp
// SPDX-FileCopyrightText: 2023-2026 Arkadiusz Bokowy and contributors
// SPDX-License-Identifier: MIT

#include "udp2tcp.h"

#include <array>
#include <chrono>
#include <functional>
#include <memory>
#include <regex>
#include <stdexcept>
#include <string>

#include <boost/asio.hpp>
#include <boost/log/trivial.hpp>

#include "utils.hpp"

namespace wg::tunnel {

namespace asio = boost::asio;
#if ENABLE_WEBSOCKET
namespace beast = boost::beast;
namespace ws = beast::websocket;
#endif
using namespace std::placeholders;
#define LOG(lvl) BOOST_LOG_TRIVIAL(lvl) << "udp2tcp::"

auto udp2tcp::run(utils::transport transport) -> void {
	m_ep_tcp_dest_cache = asio::ip::tcp::endpoint();
	LOG(info) << "run: " << utils::to_string(m_ep_udp_acc) << " >> "
	          << utils::to_string(m_ep_tcp_dest_cache);
	m_transport = transport;
#if ENABLE_WEBSOCKET
	// Ensure that the WebSocket stream will be binary
	m_ws.binary(true);
#endif
	do_send();
	LOG(debug) << "run: ready to accept connections";
}

auto udp2tcp::to_string(bool verbose) -> std::string {
	std::string str = utils::to_string(m_ep_udp_sender);
	if (verbose)
		str += " -> " + utils::to_string(m_ep_udp_acc);
	str += " >> ";
	if (verbose)
		str += utils::to_string(m_socket_tcp_dest.local_endpoint()) + " -> ";
	str += utils::to_string(m_socket_tcp_dest.remote_endpoint());
	return str;
}

auto udp2tcp::do_connect() -> void {
	try {
		m_socket_tcp_dest.async_connect(
		    m_ep_tcp_dest_cache = m_ep_tcp_dest_provider.tcp_dest_ep(),
		    [this](const auto & ec) -> void { do_connect_handler(ec); });
	} catch (const std::exception & e) {
		LOG(error) << "connect: Get destination TCP endpoint: " << e.what();
		// Handle next UDP packet
		do_send();
	}
}

auto udp2tcp::do_connect_handler(const boost::system::error_code & ec) -> void {

	if (ec) {
		LOG(error) << "connect [" << utils::to_string(m_ep_tcp_dest_cache)
		           << "]: " << ec.message();
		m_socket_tcp_dest.close();
		// Handle next UDP packet
		do_send();
		return;
	}

	LOG(debug) << "connect: Connected: peer=" << utils::to_string(m_ep_tcp_dest_cache);

	if (m_tcp_keep_alive_idle_time > 0) {
		LOG(debug) << "tcp-keepalive [" << utils::to_string(m_socket_tcp_dest.remote_endpoint())
		           << "]: idle=" << m_tcp_keep_alive_idle_time;
		utils::socket_set_keep_alive_idle(m_socket_tcp_dest, m_tcp_keep_alive_idle_time);
		m_socket_tcp_dest.set_option(asio::socket_base::keep_alive(true));
		m_socket_tcp_dest.set_option(asio::socket_base::linger(true, 0));
	}

#if ENABLE_WEBSOCKET
	if (m_transport == utils::transport::websocket) {
		// Set suggested timeout settings for the websocket client
		m_ws.set_option(ws::stream_base::timeout::suggested(beast::role_type::client));
		// Modify the client handshake request headers
		m_ws.set_option(ws::stream_base::decorator([&](ws::request_type & req) -> void {
			for (const auto & [key, value] : m_ws_headers)
				req.set(key, value);
		}));
		LOG(debug) << "connect: Handshake: peer=" << utils::to_string(m_ep_tcp_dest_cache);
		// Perform WebSocket handshake. In order to override the hard-coded "Host"
		// header, user needs to provide the "Host" header via ws_headers() method.
		m_ws.handshake("example.com", "/");
	}
#endif

	// Send UDP packet which was waiting for TCP connection
	do_send_buffer();

	// Handle next UDP packet
	do_send();
	// Start handling application-level keep-alive
	do_app_keep_alive_init();
	// Start handling TCP packets
	do_recv_init();
}

auto udp2tcp::do_app_keep_alive_init() -> void {
	do_app_keep_alive(true);
}

auto udp2tcp::do_app_keep_alive(bool init) -> void {

	// This call is a no-op if keep-alive is disabled
	if (m_app_keep_alive_idle_time == 0)
		return;

	auto time = std::chrono::seconds(m_app_keep_alive_idle_time);
	// Set or update timer and check whether the previous handler was cancelled
	if (m_app_keep_alive_timer.expires_after(time) == 0 && !init)
		return;

	LOG(trace) << "app-keepalive [" << to_string() << "]: idle=" << m_app_keep_alive_idle_time;
	m_app_keep_alive_timer.async_wait(
	    [this](const auto & ec) -> void { do_app_keep_alive_handler(ec); });
}

auto udp2tcp::do_app_keep_alive_handler(const boost::system::error_code & ec) -> void {

	if (ec) {
		if (ec == asio::error::operation_aborted)
			return;
		LOG(error) << "app-keepalive [" << to_string() << "]: " << ec.message();
		return;
	}

	LOG(debug) << "app-keepalive [" << to_string() << "]: Sending keep-alive packet";

	// Send a control packet
	utils::ip::udp::header header(m_ep_udp_sender.port(), m_ep_udp_acc.port(), 0);
	m_socket_tcp_dest.send(asio::buffer(&header, sizeof(header)));

	// Initialize next keep-alive timer
	do_app_keep_alive_init();
}

auto udp2tcp::do_send() -> void {
	m_socket_udp_acc.async_receive_from(
	    asio::buffer(m_buffer_send), m_ep_udp_sender,
	    [this](const auto & ec, size_t length) -> void { do_send_handler(ec, length); });
}

auto udp2tcp::do_send_buffer() -> void {
	LOG(trace) << "send [" << to_string(true) << "]: len=" << m_buffer_send_length;
	switch (m_transport) {
	case utils::transport::raw: {
		// Send payload with attached UDP header
		utils::ip::udp::header header(m_ep_udp_sender.port(), m_ep_udp_acc.port(),
		                              static_cast<uint16_t>(m_buffer_send_length));
		const std::array<asio::const_buffer, 2> iovec{ asio::buffer(&header, sizeof(header)),
			                                           asio::buffer(m_buffer_send,
			                                                        m_buffer_send_length) };
		asio::write(m_socket_tcp_dest, iovec);
	} break;
#if ENABLE_WEBSOCKET
	case utils::transport::websocket:
		m_ws.write(asio::buffer(m_buffer_send, m_buffer_send_length));
		break;
#endif
	}
}

auto udp2tcp::do_send_handler(const boost::system::error_code & ec, size_t length) -> void {

	if (ec) {
		LOG(error) << "send [" << to_string() << "]: " << ec.message();
		// Try to recover from error
		do_send();
		return;
	}

	// Save the length of the payload
	m_buffer_send_length = length;

	if (!m_socket_tcp_dest.is_open()) {
		do_connect();
		return;
	}

	do_send_buffer();
	do_app_keep_alive();

	// Handle next UDP packet
	do_send();
}

auto udp2tcp::do_recv_init() -> void {
	switch (m_transport) {
	case utils::transport::raw:
		do_recv(sizeof(utils::ip::udp::header), true);
		break;
#if ENABLE_WEBSOCKET
	case utils::transport::websocket:
		do_ws_recv();
		break;
#endif
	}
}

auto udp2tcp::do_recv(std::size_t rlen, bool ctrl) -> void {
	m_buffer_recv.consume(m_buffer_recv.size()); // Clear any previous data
	asio::async_read(m_socket_tcp_dest, m_buffer_recv, asio::transfer_exactly(rlen),
	                 [this, ctrl](const auto & ec, size_t length) -> void {
		                 do_recv_handler(ec, length, ctrl);
	                 });
}

auto udp2tcp::do_recv_handler(const boost::system::error_code & ec, size_t length, bool ctrl)
    -> void {

	if (ec) {
		if (ec == asio::error::operation_aborted)
			return;
		if (ec == asio::error::eof || ec == asio::error::connection_reset) {
			LOG(debug) << "recv: Connection closed: peer="
			           << utils::to_string(m_ep_tcp_dest_cache);
			m_ep_tcp_dest_cache = asio::ip::tcp::endpoint();
			m_app_keep_alive_timer.cancel();
			m_socket_tcp_dest.close();
			return;
		}
		LOG(error) << "recv [" << to_string() << "]: " << ec.message();
		// Try to recover from error
		do_recv_init();
		return;
	}

	LOG(trace) << "recv [" << to_string(true) << "]: len=" << length;

	if (ctrl) {
		const auto * header =
		    reinterpret_cast<const utils::ip::udp::header *>(m_buffer_recv.data().data());
		if (!header->valid()) {
			LOG(warning) << "recv [" << to_string() << "]: Invalid UDP header";
			// Handle next TCP packet
			do_recv_init();
			return;
		}
		// Check if the packet is a control packet
		if (header->m_length == 0) {
			// Handle next TCP packet
			do_recv_init();
			return;
		}
		// Handle UDP packet payload
		do_recv(header->m_length);
		return;
	}

	if (m_ep_udp_sender.port() != 0) {
		m_socket_udp_acc.send_to(m_buffer_recv.data(), m_ep_udp_sender);
		do_app_keep_alive();
	}

	// Handle next TCP packet
	do_recv_init();
}

#if ENABLE_WEBSOCKET

auto udp2tcp::do_ws_recv() -> void {
	m_ws_buffer_recv.clear();
	m_ws.async_read(m_ws_buffer_recv, [this](const auto & ec, size_t length) -> void {
		do_ws_recv_handler(ec, length);
	});
}

auto udp2tcp::do_ws_recv_handler(const boost::system::error_code & ec, size_t length) -> void {

	if (ec) {
		if (ec == asio::error::operation_aborted)
			return;
		if (ec == asio::error::eof || ec == asio::error::connection_reset) {
			LOG(debug) << "recv: Connection closed: peer="
			           << utils::to_string(m_ep_tcp_dest_cache);
			m_ep_tcp_dest_cache = asio::ip::tcp::endpoint();
			m_socket_tcp_dest.close();
			return;
		}
		LOG(error) << "recv [" << to_string() << "]: " << ec.message();
		// Try to recover from error
		do_ws_recv();
		return;
	}

	LOG(trace) << "recv [" << to_string(true) << "]: len=" << length;

	if (m_ep_udp_sender.port() != 0)
		m_socket_udp_acc.send_to(m_ws_buffer_recv.data(), m_ep_udp_sender);

	// Handle next TCP packet
	do_ws_recv();
}

#endif

#if ENABLE_NGROK
auto udp2tcp_dest_provider_ngrok::tcp_dest_ep() -> asio::ip::tcp::endpoint {
	if (!m_endpoint_filter_id.empty()) {
		LOG(debug) << "tcp-provider-ngrok: id=" << m_endpoint_filter_id;
		for (const auto & ep : m_client.endpoints())
			if (ep.id == m_endpoint_filter_id)
				return { ep.address(), ep.port };
		throw std::runtime_error("Endpoint '" + m_endpoint_filter_id + "' not found");
	}
	if (!m_endpoint_filter_uri.empty()) {
		LOG(debug) << "tcp-provider-ngrok: uri=" << m_endpoint_filter_uri;
		auto regex = std::regex(m_endpoint_filter_uri, std::regex::icase);
		for (const auto & ep : m_client.endpoints())
			if (std::regex_match(ep.uri(), regex))
				return { ep.address(), ep.port };
		throw std::runtime_error("Endpoint matching '" + m_endpoint_filter_uri + "' not found");
	}
	throw std::runtime_error("Endpoint filter not set");
}
#endif

}; // namespace wg::tunnel
