#pragma once
#include <optional>
#include <string>
inline std::optional<std::string> portable_path(const std::string& raw){
    if(raw.empty() || raw.front()=='/')return std::nullopt;
    return raw;
}
