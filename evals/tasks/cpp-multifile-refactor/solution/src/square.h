#pragma once

#include "shape.h"

class Square : public Shape {
public:
    explicit Square(double side) : side_(side) {}
    std::string name() const override { return "square"; }
    double area() const override;

private:
    double side_;
};
