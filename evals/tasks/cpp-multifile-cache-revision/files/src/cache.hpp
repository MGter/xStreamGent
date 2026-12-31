#pragma once
#include <cstddef>
#include <map>
#include <optional>
#include <string>
class Store{
    std::map<std::string,int> entries_;
    std::size_t revision_=0;
public:
    void set(const std::string& key,int value);
    bool erase(const std::string& key);
    std::optional<int> get(const std::string& key) const;
    std::size_t revision() const{return revision_;}
};
class Cache{
    const Store& store_;
    std::map<std::string,std::optional<int>> cached_;
    std::size_t seen_;
public:
    explicit Cache(const Store& s):store_(s),seen_(s.revision()){}
    std::optional<int> get(const std::string& key);
};
