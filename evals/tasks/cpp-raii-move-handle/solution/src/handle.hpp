#pragma once
#include <utility>
struct Tracker {
    int counts[8]{};
    void release(int id) noexcept { ++counts[id]; }
};
class Handle {
    Tracker* tracker_;
    int id_;
public:
    Handle(Tracker& tracker, int id) : tracker_(&tracker), id_(id) {}
    Handle(const Handle&) = delete;
    Handle& operator=(const Handle&) = delete;
    Handle(Handle&& other) noexcept : tracker_(other.tracker_), id_(std::exchange(other.id_, -1)) {}
    Handle& operator=(Handle&& other) noexcept {
        if (this != &other) {
            if (id_ >= 0) tracker_->release(id_);
            tracker_ = other.tracker_;
            id_ = std::exchange(other.id_, -1);
        }
        return *this;
    }
    ~Handle() { if(id_ >= 0) tracker_->release(id_); }
    int id() const noexcept { return id_; }
};
