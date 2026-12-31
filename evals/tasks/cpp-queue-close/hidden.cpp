#include <cstdlib>
#include <iostream>
#define REQUIRE(expr) do { if (!(expr)) { std::cerr << "contract failure: " << #expr << "\n"; return 1; } } while (false)
#include "queue.hpp"
#include <future>
#include <chrono>
using namespace std::chrono_literals;
int main(){ClosingQueue q; std::promise<void> started; auto f=std::async(std::launch::async,[&]{started.set_value();return q.pop();}); started.get_future().wait(); auto state=f.wait_for(30ms); bool pushed=q.push(31); q.close(); REQUIRE(state==std::future_status::timeout); REQUIRE(pushed); REQUIRE(f.get()==31); REQUIRE(!q.pop()); REQUIRE(!q.push(99)); ClosingQueue r; auto a=std::async(std::launch::async,[&]{return r.pop();}); auto b=std::async(std::launch::async,[&]{return r.pop();}); r.close(); r.close(); REQUIRE(!a.get()); REQUIRE(!b.get()); ClosingQueue s; s.push(1);s.push(2);s.close(); REQUIRE(s.pop()==1); REQUIRE(s.pop()==2); REQUIRE(!s.pop());}
