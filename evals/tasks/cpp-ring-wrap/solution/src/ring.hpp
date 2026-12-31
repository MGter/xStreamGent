#pragma once
#include <vector>
#include <optional>
#include <stdexcept>
#include <cstddef>
class Ring {
    std::vector<int> data_;
    std::size_t head_=0, size_=0;
public:
    explicit Ring(std::size_t n):data_(n){if(!n) throw std::invalid_argument("capacity");}
    bool push(int v){
        if(size_==data_.size()) return false;
        data_[(head_+size_)%data_.size()]=v; ++size_; return true;
    }
    std::optional<int> pop(){
        if(!size_) return std::nullopt;
        int result=data_[head_]; head_=(head_+1)%data_.size(); --size_; return result;
    }
    std::size_t size() const {return size_;}
};
