#pragma once

#include <memory>
#include <vector>

#include "shape.h"

double total_area(const std::vector<std::unique_ptr<Shape>>& shapes);
void print_report(const std::vector<std::unique_ptr<Shape>>& shapes);
