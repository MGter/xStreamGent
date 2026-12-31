#include "aggregate.hpp"
bool valid_record(const Record& r){return !r.stream.empty() && r.bytes>=0;}
