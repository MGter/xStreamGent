#include "report.h"

#include <iomanip>
#include <iostream>

double total_area(const std::vector<std::unique_ptr<Shape>>& shapes) {
    double total = 0.0;
    for (const auto& shape : shapes) {
        total += shape->area();
    }
    return total;
}

void print_report(const std::vector<std::unique_ptr<Shape>>& shapes) {
    std::cout << std::fixed << std::setprecision(2);
    for (const auto& shape : shapes) {
        double area = shape->area();
        std::cout << shape->name() << " " << area << "\n";
    }
    std::cout << "total " << total_area(shapes) << "\n";
}
