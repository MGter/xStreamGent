#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "handle.hpp"
#include <type_traits>
int main(){static_assert(!std::is_copy_constructible_v<Handle>); static_assert(std::is_nothrow_move_constructible_v<Handle>); Tracker t,u; {Handle a(t,2), b(u,3); b=std::move(a); REQUIRE(a.id()==-1); REQUIRE(u.counts[3]==1); b=std::move(b); REQUIRE(b.id()==2); Handle c(std::move(b)); REQUIRE(b.id()==-1); REQUIRE(c.id()==2);} REQUIRE(t.counts[2]==1); REQUIRE(u.counts[3]==1);}
