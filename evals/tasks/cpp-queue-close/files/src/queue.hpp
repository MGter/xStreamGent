#pragma once
#include <condition_variable>
#include <mutex>
#include <queue>
#include <optional>
class ClosingQueue{
    std::mutex mutex_;
    std::condition_variable cv_;
    std::queue<int> items_;
    bool closed_=false;
public:
    bool push(int value){std::lock_guard<std::mutex> lock(mutex_);items_.push(value);cv_.notify_one();return true;}
    std::optional<int> pop(){
        std::unique_lock<std::mutex> lock(mutex_);
        if(items_.empty())return std::nullopt;
        int value=items_.front();items_.pop();return value;
    }
    void close(){std::lock_guard<std::mutex> lock(mutex_);closed_=true;}
};
