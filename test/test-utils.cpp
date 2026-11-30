// wg-tcp-tunnel - test-utils.cpp
// SPDX-FileCopyrightText: 2026 Arkadiusz Bokowy and contributors
// SPDX-License-Identifier: MIT

#define BOOST_TEST_MODULE UtilsTest
#include <boost/test/included/unit_test.hpp>

#include "utils.hpp"

BOOST_AUTO_TEST_CASE(udp_header_checksum) {
	wg::utils::ip::udp::header packet(0x1111, 0x2222, 0x3333);
	BOOST_TEST(packet.m_crc16 == 0xd501);
	BOOST_TEST(packet.valid());
	packet.m_length ^= 1;
	BOOST_TEST(!packet.valid());
}

BOOST_AUTO_TEST_CASE(http_header_splitting) {
	const auto [name, value] = wg::utils::http::split_header("Host:  example.com:443");
	BOOST_TEST(name == "Host");
	BOOST_TEST(value == "example.com:443");
	BOOST_CHECK_THROW(wg::utils::http::split_header("invalid"), std::invalid_argument);
}

BOOST_AUTO_TEST_CASE(host_port_splitting) {
	const auto [host, port] = wg::utils::split_host_port("example.com:443");
	BOOST_TEST(host == "example.com");
	BOOST_TEST(port == 443);
	BOOST_CHECK_THROW(wg::utils::split_host_port("example.com"), std::invalid_argument);
	BOOST_CHECK_THROW(wg::utils::split_host_port("example.com:invalid"), std::invalid_argument);
}
