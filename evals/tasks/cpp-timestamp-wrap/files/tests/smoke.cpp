#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "timestamp.hpp"
int main(){Timestamp t; REQUIRE(t.extend(0xfffffffeu)==4294967294LL); REQUIRE(t.extend(2)==4294967298LL);}
