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
#include <pybind11/stl.h>
#include "aes_gcm_crypt.hpp"

namespace py = pybind11;

PYBIND11_MODULE(aes_gcm_crypt, m) {
    m.doc() = "AES-128-GCM (NIST SP 800-38D) wrapper"; // optional module docstring

    m.def("aes_gcm_cryption", &aes_gcm_crypt, py::arg("x"), py::arg("iv"), py::arg("key"), py::arg("mode"),
        py::arg("aad") = at::Tensor(), py::arg("tag_in") = at::Tensor(),
        "aes gcm crypt; returns tuple (out, tag_out). mode: 1=encrypt, 0=decrypt");
}
