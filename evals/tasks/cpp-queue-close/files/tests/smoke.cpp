#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "queue.hpp"
int main(){ClosingQueue q; REQUIRE(q.push(4)); q.close(); REQUIRE(!q.push(5)); REQUIRE(q.pop()==4); REQUIRE(!q.pop());}
