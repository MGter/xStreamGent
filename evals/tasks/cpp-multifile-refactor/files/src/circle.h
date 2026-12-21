#pragma once

#include "shape.h"

class Circle : public Shape {
public:
    explicit Circle(double radius) : radius_(radius) {}
    std::string name() const override { return "circle"; }
    int area() const override;

private:
    double radius_;
};
