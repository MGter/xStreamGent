#pragma once
#include <map>
#include <sstream>
#include <string>
inline std::map<std::string,std::string> read_config(const std::string& text){
    std::map<std::string,std::string> values;
    std::istringstream stream(text);
    std::string line;
    while(std::getline(stream,line)){
        auto pos=line.find('=');
        if(pos==std::string::npos)continue;
        values.emplace(line.substr(0,pos),line.substr(pos+1));
    }
    return values;
}
