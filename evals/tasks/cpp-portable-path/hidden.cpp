#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "path.hpp"
int main(){for(auto s:{"","/a","\\a","\\\\server\\share","C:relative","C:\\a","a/../../b","./","a/.."}){REQUIRE(!portable_path(s));} REQUIRE(!portable_path(std::string("a\0b",3))); REQUIRE(portable_path("a/.//file..txt")=="a/file..txt"); REQUIRE(portable_path("a b/\xe4\xb8\xad")=="a b/\xe4\xb8\xad"); REQUIRE(portable_path(" a ")==" a ");}
