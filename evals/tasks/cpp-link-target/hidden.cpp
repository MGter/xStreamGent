#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "calc.hpp"
int main(){for(int i=-4;i<5;++i){REQUIRE(add(i,7)==i+7); REQUIRE(scale(i,-3)==i*(-3));} REQUIRE(scale(0,99)==0);}
