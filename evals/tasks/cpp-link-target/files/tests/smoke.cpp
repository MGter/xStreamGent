#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "calc.hpp"
int main(){REQUIRE(add(2,3)==5); REQUIRE(scale(2,3)==6);}
