#include "cache.hpp"
std::optional<int> Cache::get(const std::string& key){auto it=cached_.find(key);if(it!=cached_.end())return it->second;auto v=store_.get(key);cached_[key]=v;return v;}
