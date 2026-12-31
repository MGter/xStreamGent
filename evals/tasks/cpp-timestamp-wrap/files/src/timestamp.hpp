#pragma once
#include <cstdint>
class Timestamp {
    bool initialized_=false;
    std::int64_t latest_=0;
public:
    std::int64_t extend(std::uint32_t raw){
        if(!initialized_){latest_=raw;initialized_=true;return latest_;}
        latest_=raw; return latest_;
    }
};
