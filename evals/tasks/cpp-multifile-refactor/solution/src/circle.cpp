#include "circle.h"

double Circle::area() const {
    const double pi = 3.14159265358979323846;
    return pi * radius_ * radius_;
}
