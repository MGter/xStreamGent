#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "handle.hpp"
int main(){Tracker t; {Handle a(t,1); Handle b(std::move(a)); REQUIRE(a.id()==-1); REQUIRE(b.id()==1);} REQUIRE(t.counts[1]==1);}
