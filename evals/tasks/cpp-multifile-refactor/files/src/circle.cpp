#include "circle.h"

int Circle::area() const {
    const double pi = 3.14159265358979323846;
    return static_cast<int>(pi * radius_ * radius_);
}
