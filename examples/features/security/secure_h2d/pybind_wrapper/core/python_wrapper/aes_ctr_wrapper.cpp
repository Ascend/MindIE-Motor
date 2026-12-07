// Copyright (c) Huawei Technologies Co., Ltd. 2026-2026. All Rights Reserved.
// MindIE-Motor is licensed under Mulan PSL v2.
// You can use this software according to the terms and conditions of the Mulan PSL v2.
// You may obtain a copy of Mulan PSL v2 at:
//         http://license.coscl.org.cn/MulanPSL2
// THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
// EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
// MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
// See the Mulan PSL v2 for more details.

#include <pybind11/pybind11.h>

#include "aes_ctr_crypt.hpp"

namespace py = pybind11;

PYBIND11_MODULE(aes_ctr_crypt, m) {
    m.doc() = " NIST AES CTR 128"; // optional module docstring

    m.def("aes_ctr_cryption", &aes_ctr_crypt, py::arg("x"), py::arg("iv"), py::arg("key"), py::arg("mode"),
        py::return_value_policy::take_ownership, "aes ctr crypt");
}
