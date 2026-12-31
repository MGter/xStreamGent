#pragma once
#include <cstdint>
#include <vector>
inline bool decode_frame(const std::vector<std::uint8_t>& input, std::vector<std::uint8_t>& payload){
    if(input.size()<2)return false;
    std::size_t n=input[0]*256u+input[1];
    if(input.size()-2!=n)return false;
    std::vector<std::uint8_t> result(input.begin()+2,input.end());
    payload.swap(result);
    return true;
}
