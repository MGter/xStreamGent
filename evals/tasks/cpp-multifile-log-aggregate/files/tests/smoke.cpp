#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "aggregate.hpp"
int main(){auto t=aggregate({{"a",1,2},{"b",1,3},{"a",1,200}}); REQUIRE(t.unique==2); REQUIRE(t.bytes==5);}
