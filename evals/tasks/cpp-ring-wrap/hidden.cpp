#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "ring.hpp"
#include <deque>
int main(){try{Ring zero(0); return 1;}catch(const std::invalid_argument&){} for(std::size_t n: {1u,2u,5u,17u}){Ring r(n); std::deque<int> expected; for(int i=0;i<300;++i){if(i%4!=0){bool ok=expected.size()<n; REQUIRE(r.push(i)==ok); if(ok)expected.push_back(i);}else{auto v=r.pop(); if(expected.empty()){REQUIRE(!v);}else{REQUIRE(v==expected.front());expected.pop_front();}} REQUIRE(r.size()==expected.size());}while(!expected.empty()){REQUIRE(r.pop()==expected.front());expected.pop_front();}REQUIRE(!r.pop()); REQUIRE(r.size()==0);}}
