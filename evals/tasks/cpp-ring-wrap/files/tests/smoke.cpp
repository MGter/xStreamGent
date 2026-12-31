#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "ring.hpp"
int main(){Ring r(2); REQUIRE(r.push(11)); REQUIRE(r.push(22)); REQUIRE(!r.push(33)); REQUIRE(r.pop()==11); REQUIRE(r.push(33)); REQUIRE(r.pop()==22); REQUIRE(r.pop()==33);}
