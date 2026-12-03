// Microbenchmark de Tensor Cores con cuBLAS (cublasGemmEx): TFLOPS en BF16 y FP16 con
// acumulacion FP32 (lo que limita NVIDIA en GeForce y libera gpu-unlock), FP16 con acumulacion
// FP16 (nunca limitado, sirve de referencia) y TF32. Ver docs/gpu-unlock.md.
//
// Compilar y correr en el octoserver (n=6144 entra en la VRAM que deja libre Strata):
//   docker run --rm -v "$PWD/scripts:/w" -w /w nvidia/cuda:12.8.1-devel-ubuntu24.04 \
//     nvcc -O2 -arch=sm_86 gemm-tensor-bench.cu -lcublas -o /w/gemm-tensor-bench
//   docker run --rm --gpus device=1 -v "$PWD/scripts:/w" -w /w \
//     nvidia/cuda:12.8.1-devel-ubuntu24.04 ./gemm-tensor-bench 6144
// Las matrices se llenan con un patron fijo: solo importa el tiempo, no el resultado.
#include <cublas_v2.h>
#include <cuda_runtime.h>
#include <cuda_bf16.h>
#include <cuda_fp16.h>
#include <cstdio>
#include <cstdlib>
// usage: gemm N  -> TFLOPS for BF16(FP32 acc), FP16(FP32 acc), FP16(FP16 acc), TF32
static double run(cublasHandle_t h,int n,cudaDataType t,cublasComputeType_t ct,void*A,void*B,void*C,cudaDataType ctp){
  float a32=1,b32=0; __half a16=__float2half(1.f),b16=__float2half(0.f);
  const void*al=(ct==CUBLAS_COMPUTE_16F)?(void*)&a16:(void*)&a32; const void*be=(ct==CUBLAS_COMPUTE_16F)?(void*)&b16:(void*)&b32;
  for(int i=0;i<5;i++) cublasGemmEx(h,CUBLAS_OP_N,CUBLAS_OP_N,n,n,n,al,A,t,n,B,t,n,be,C,ctp,n,ct,CUBLAS_GEMM_DEFAULT);
  cudaEvent_t s,e; cudaEventCreate(&s); cudaEventCreate(&e); int it=50;
  cudaEventRecord(s); for(int i=0;i<it;i++) cublasGemmEx(h,CUBLAS_OP_N,CUBLAS_OP_N,n,n,n,al,A,t,n,B,t,n,be,C,ctp,n,ct,CUBLAS_GEMM_DEFAULT);
  cudaEventRecord(e); cudaEventSynchronize(e); float ms; cudaEventElapsedTime(&ms,s,e);
  return 2.0*n*n*(double)n*it/(ms/1e3)/1e12;
}
int main(int c,char**v){int n=c>1?atoi(v[1]):4096; cublasHandle_t h; cublasCreate(&h);
  void*A,*B,*C; cudaMalloc(&A,(size_t)n*n*4); cudaMalloc(&B,(size_t)n*n*4); cudaMalloc(&C,(size_t)n*n*4);
  cudaMemset(A,0x3c,(size_t)n*n*4); cudaMemset(B,0x3c,(size_t)n*n*4);
  printf("n=%d bf16_fp32acc=%.1f fp16_fp32acc=%.1f fp16_fp16acc=%.1f tf32=%.1f TFLOPS\n",n,
   run(h,n,CUDA_R_16BF,CUBLAS_COMPUTE_32F,A,B,C,CUDA_R_32F),
   run(h,n,CUDA_R_16F,CUBLAS_COMPUTE_32F,A,B,C,CUDA_R_32F),
   run(h,n,CUDA_R_16F,CUBLAS_COMPUTE_16F,A,B,C,CUDA_R_16F),
   run(h,n,CUDA_R_32F,CUBLAS_COMPUTE_32F_FAST_TF32,A,B,C,CUDA_R_32F));}
