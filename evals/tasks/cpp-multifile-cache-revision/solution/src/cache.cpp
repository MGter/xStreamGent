#include "cache.hpp"
std::optional<int> Cache::get(const std::string& key){if(seen_!=store_.revision()){cached_.clear();seen_=store_.revision();}auto it=cached_.find(key);if(it!=cached_.end())return it->second;auto v=store_.get(key);cached_[key]=v;return v;}
