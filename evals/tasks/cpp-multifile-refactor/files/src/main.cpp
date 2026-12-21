#include <memory>
#include <vector>

#include "circle.h"
#include "report.h"
#include "square.h"

int main() {
    std::vector<std::unique_ptr<Shape>> shapes;
    shapes.push_back(std::make_unique<Circle>(1.0));
    shapes.push_back(std::make_unique<Square>(1.5));
    print_report(shapes);
    return 0;
}
