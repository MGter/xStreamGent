cmake_minimum_required(VERSION 3.10)
project(shapes CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

add_executable(shapes src/main.cpp src/circle.cpp src/square.cpp src/report.cpp)
