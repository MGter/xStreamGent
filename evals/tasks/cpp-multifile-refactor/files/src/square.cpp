#include "square.h"

int Square::area() const {
    return static_cast<int>(side_ * side_);
}
