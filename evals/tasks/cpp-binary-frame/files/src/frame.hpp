#pragma once
#include <cstdint>
#include <vector>
inline bool decode_frame(const std::vector<std::uint8_t>& input, std::vector<std::uint8_t>& payload){
    if(input.size()<2)return false;
    std::size_t n=input[0]+input[1]*256u;
    if(input.size()<n+2)return false;
    payload.assign(input.begin()+2,input.begin()+2+n);
    return true;
}
