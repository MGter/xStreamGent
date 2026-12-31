#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "path.hpp"
int main(){REQUIRE(portable_path("a\\.\\b//c")=="a/b/c"); REQUIRE(!portable_path("a/../b"));}
