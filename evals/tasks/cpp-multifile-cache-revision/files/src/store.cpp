#include "cache.hpp"
void Store::set(const std::string& key,int value){entries_[key]=value;}
bool Store::erase(const std::string& key){return entries_.erase(key)>0;}
std::optional<int> Store::get(const std::string& key) const {auto it=entries_.find(key);if(it==entries_.end())return std::nullopt;return it->second;}
