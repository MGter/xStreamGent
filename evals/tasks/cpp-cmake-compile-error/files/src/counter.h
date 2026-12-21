#pragma once

#include <vector>

class Counter {
public:
    void add(int value);
    int total() const;
    int max() const;

private:
    std::vector<int> values_;
};
