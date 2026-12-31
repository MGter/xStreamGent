#pragma once
#include <optional>
#include <string>
#include <algorithm>
#include <sstream>
inline std::optional<std::string> portable_path(const std::string& raw){
    if(raw.empty()||raw.find(':')!=std::string::npos||raw.find('\0')!=std::string::npos)return std::nullopt;
    auto normalized=raw;std::replace(normalized.begin(),normalized.end(),'\\','/');
    if(normalized.front()=='/')return std::nullopt;
    std::istringstream stream(normalized);
    std::string part,result;
    while(std::getline(stream,part,'/')){
        if(part.empty()||part==".")continue;
        if(part=="..")return std::nullopt;
        if(!result.empty())result+='/';
        result+=part;
    }
    if(result.empty())return std::nullopt;
    return result;
}
