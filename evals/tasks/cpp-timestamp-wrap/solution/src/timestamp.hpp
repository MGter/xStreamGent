#pragma once
#include <cstdint>
class Timestamp {
    bool initialized_=false;
    std::int64_t latest_=0;
public:
    std::int64_t extend(std::uint32_t raw){
        if(!initialized_){latest_=raw;initialized_=true;return latest_;}
        constexpr std::int64_t modulus=INT64_C(4294967296);
        std::int64_t candidate=(latest_/modulus)*modulus+raw;
        if(candidate-latest_ >= modulus/2)candidate-=modulus;
        else if(latest_-candidate > modulus/2)candidate+=modulus;
        if(candidate>latest_)latest_=candidate;
        return candidate;
    }
};
