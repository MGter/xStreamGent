#pragma once
#include <cstdint>
#include <string>
#include <vector>
struct Record {std::string stream; std::uint64_t sequence; std::int64_t bytes;};
struct Totals {std::size_t unique; std::int64_t bytes; std::size_t invalid;};
bool valid_record(const Record& r);
Totals aggregate(const std::vector<Record>& records);
