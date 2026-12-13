#include <stddef.h>
#include <stdint.h>

static inline void update_row(const uint8_t *image, ptrdiff_t pixel_stride,
                              float *restrict background, float *restrict residual,
                              size_t width, float alpha)
{
    for (size_t x = 0; x < width; ++x) {
        const float previous = background[x];
        const float delta = (float)image[(ptrdiff_t)x * pixel_stride] - previous;
        residual[x] = delta;
        background[x] = previous + alpha * delta;
    }
}

void oorb_ewma(const uint8_t *restrict image, ptrdiff_t row_stride,
               ptrdiff_t pixel_stride, float *restrict background,
               float *restrict residual, size_t width, size_t height, float alpha)
{
    for (size_t y = 0; y < height; ++y) {
        const uint8_t *row = image + (ptrdiff_t)y * row_stride;
        float *row_background = background + y * width;
        float *row_residual = residual + y * width;

        // Specialize the common layouts so the compiler can vectorize the loads.
        if (pixel_stride == 1) {
            update_row(row, 1, row_background, row_residual, width, alpha);
        } else if (pixel_stride == 3) {
            update_row(row, 3, row_background, row_residual, width, alpha);
        } else {
            update_row(row, pixel_stride, row_background, row_residual, width, alpha);
        }
    }
}
