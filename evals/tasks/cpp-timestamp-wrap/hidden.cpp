#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "timestamp.hpp"
int main(){Timestamp t; REQUIRE(t.extend(0xfffffff0u)==4294967280LL); REQUIRE(t.extend(8)==4294967304LL); REQUIRE(t.extend(0xfffffffau)==4294967290LL); REQUIRE(t.extend(12)==4294967308LL); Timestamp b; REQUIRE(b.extend(4)==4); REQUIRE(b.extend(0xffffffffu)==-1); REQUIRE(b.extend(5)==5); Timestamp c; REQUIRE(c.extend(0)==0); REQUIRE(c.extend(0x80000000u)==-2147483648LL); REQUIRE(c.extend(1)==1);}
