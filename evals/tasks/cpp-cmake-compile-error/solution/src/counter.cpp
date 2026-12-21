#include "counter.h"

#include <algorithm>
#include <numeric>

void Counter::add(int value) {
    values_.push_back(value);
}

int Counter::total() const {
    return std::accumulate(values_.begin(), values_.end(), 0);
}

int Counter::max() const {
    if (values_.empty()) {
        return 0;
    }
    return *std::max_element(values_.begin(), values_.end());
}
