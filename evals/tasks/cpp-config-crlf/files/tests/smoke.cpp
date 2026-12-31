#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "config.hpp"
int main(){auto v=read_config(" k = one\r\nk=two\r\n"); REQUIRE(v.size()==1); REQUIRE(v["k"]=="two");}
