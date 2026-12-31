#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "cache.hpp"
int main(){Store s;Cache a(s),b(s);REQUIRE(s.revision()==0);REQUIRE(!s.erase("z"));REQUIRE(!a.get("x"));s.set("x",4);REQUIRE(s.revision()==1);s.set("x",4);REQUIRE(s.revision()==1);REQUIRE(a.get("x")==4);REQUIRE(b.get("x")==4);s.set("y",3);REQUIRE(s.revision()==2);s.set("x",-1);REQUIRE(s.revision()==3);REQUIRE(a.get("x")==-1);REQUIRE(b.get("y")==3);REQUIRE(s.erase("x"));REQUIRE(s.revision()==4);REQUIRE(!s.erase("x"));REQUIRE(s.revision()==4);REQUIRE(!a.get("x"));REQUIRE(!b.get("x"));REQUIRE(b.get("y")==3);}
