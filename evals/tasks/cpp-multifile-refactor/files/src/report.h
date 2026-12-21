#pragma once

#include <memory>
#include <vector>

#include "shape.h"

int total_area(const std::vector<std::unique_ptr<Shape>>& shapes);
void print_report(const std::vector<std::unique_ptr<Shape>>& shapes);
