#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "cache.hpp"
int main(){Store s;Cache c(s);REQUIRE(!c.get("a"));s.set("a",1);REQUIRE(c.get("a")==1);s.erase("a");REQUIRE(!c.get("a"));}
