#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "frame.hpp"
int main(){std::vector<std::uint8_t> out{17}; REQUIRE(!decode_frame({},out)); REQUIRE(!decode_frame({0},out)); REQUIRE(!decode_frame({0,1},out)); REQUIRE(!decode_frame({0,1,7,8},out)); REQUIRE((out==std::vector<std::uint8_t>{17})); REQUIRE(decode_frame({0,0},out)); REQUIRE(out.empty()); std::vector<std::uint8_t> big(260,42); big[0]=1;big[1]=2; REQUIRE(decode_frame(big,out)); REQUIRE(out.size()==258); REQUIRE(out.back()==42); std::vector<std::uint8_t> alias{0,3,8,9,10}; REQUIRE(decode_frame(alias,alias)); REQUIRE((alias==std::vector<std::uint8_t>{8,9,10}));}
