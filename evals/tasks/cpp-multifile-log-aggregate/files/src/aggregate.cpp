#include "aggregate.hpp"
#include <set>
Totals aggregate(const std::vector<Record>& records){
    Totals t{0,0,0};
    std::set<std::uint64_t> seen;
    for(const auto& r:records){
        if(!valid_record(r)){++t.invalid;continue;}
        if(seen.insert(r.sequence).second){++t.unique;t.bytes+=r.bytes;}
    }
    return t;
}
