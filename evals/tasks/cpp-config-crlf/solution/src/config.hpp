#pragma once
#include <map>
#include <sstream>
#include <string>
inline std::string trim_config(std::string s){
    auto first=s.find_first_not_of(" \t\r");
    if(first==std::string::npos)return {};
    return s.substr(first,s.find_last_not_of(" \t\r")-first+1);
}
inline std::map<std::string,std::string> read_config(const std::string& text){
    std::map<std::string,std::string> values;
    std::istringstream stream(text);
    std::string line;
    while(std::getline(stream,line)){
        line=trim_config(line);
        if(line.empty() || line.front()=='#')continue;
        auto pos=line.find('=');
        if(pos==std::string::npos)continue;
        auto key=trim_config(line.substr(0,pos));
        if(!key.empty())values[key]=trim_config(line.substr(pos+1));
    }
    return values;
}
