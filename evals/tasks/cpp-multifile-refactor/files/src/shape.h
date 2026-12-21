#pragma once

#include <string>

class Shape {
public:
    virtual ~Shape() = default;
    virtual std::string name() const = 0;
    virtual int area() const = 0;
};
