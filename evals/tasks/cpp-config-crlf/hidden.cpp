#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "config.hpp"
int main(){auto v=read_config("  # comment=x\r\n \t\r\nmissing\n =bad\nkey=first\nkey = a=b#c \t\r\nempty=\nname=\xe4\xb8\xad\xe6\x96\x87"); REQUIRE(v.size()==3); REQUIRE(v["key"]=="a=b#c"); REQUIRE(v["empty"].empty()); REQUIRE(v["name"]=="\xe4\xb8\xad\xe6\x96\x87"); REQUIRE(read_config("# x=y\n").empty());}
