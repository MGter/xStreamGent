#include "cache.hpp"
void Store::set(const std::string& key,int value){auto old=get(key); if(old!=value){entries_[key]=value;++revision_;}}
bool Store::erase(const std::string& key){if(!entries_.erase(key))return false; ++revision_;return true;}
std::optional<int> Store::get(const std::string& key) const {auto it=entries_.find(key);if(it==entries_.end())return std::nullopt;return it->second;}
