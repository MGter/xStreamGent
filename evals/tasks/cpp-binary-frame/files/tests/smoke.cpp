#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "frame.hpp"
int main(){std::vector<std::uint8_t> out{9}; REQUIRE(decode_frame({0,2,4,5},out)); REQUIRE((out==std::vector<std::uint8_t>{4,5})); REQUIRE(!decode_frame({0,2,4},out));}
