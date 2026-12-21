#include "report.h"

#include <iostream>

int total_area(const std::vector<std::unique_ptr<Shape>>& shapes) {
    int total = 0;
    for (const auto& shape : shapes) {
        total += shape->area();
    }
    return total;
}

void print_report(const std::vector<std::unique_ptr<Shape>>& shapes) {
    for (const auto& shape : shapes) {
        int area = shape->area();
        std::cout << shape->name() << " " << area << "\n";
    }
    std::cout << "total " << total_area(shapes) << "\n";
}
