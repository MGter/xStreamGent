#include <iostream>

#include "counter.h"

int main() {
    Counter counter;
    counter.add(1);
    counter.add(2);
    counter.add(3);
    const Counter& view = counter;
    std::cout << "total=" << view.total() << "\n";
    std::cout << "max=" << view.max() << "\n";
    return 0;
}
