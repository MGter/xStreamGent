#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "aggregate.hpp"
int main(){auto z=aggregate({}); REQUIRE(z.unique==0 && z.bytes==0 && z.invalid==0); auto t=aggregate({{"",1,1},{"a",0,-3},{"a",0,5},{"a",0,99},{"b",0,8},{"c",9,0},{"a",0,-1}}); REQUIRE(t.unique==3); REQUIRE(t.bytes==13); REQUIRE(t.invalid==3); REQUIRE(valid_record({"m",0,0})); REQUIRE(!valid_record({"",7,0})); REQUIRE(!valid_record({"m",7,-1}));}
