// Feasibility check for the third test run: one C++20 source, Vulkan loaded at run time (no link-time
// dependency on a Vulkan library), GLFW for the window. Built from one Linux host for Linux, Windows and macOS.
//   check --render out.ppm [width height]   draw a tile map off screen (no window, no display) and save it
//   check --window [frames]                 open a GLFW window for a few frames (proves the windowing link)
// It also answers the command line of the game's build contract (seed/.adw/rules/build.md), so the merge gate,
// the archive verification and the progress report can be rehearsed on real binaries before any game exists:
//   check --headless --ticks N --seed S [--demo]                  a toy simulation; prints "state-hash: <hex>"
//   check --screenshot out.ppm --ticks N --seed S [--demo] [--width W --height H]
#define VK_NO_PROTOTYPES
#include <vulkan/vulkan.h>
#define GLFW_INCLUDE_NONE
#include <GLFW/glfw3.h>

#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <stdexcept>
#include <string>
#include <vector>

#if defined(_WIN32)
#include <windows.h>
static void* open_vulkan() { return LoadLibraryA("vulkan-1.dll"); }
static void* symbol(void* lib, const char* name) { return reinterpret_cast<void*>(GetProcAddress(static_cast<HMODULE>(lib), name)); }
#else
#include <dlfcn.h>
static void* open_vulkan() {
#if defined(__APPLE__)
    for (const char* name : {"libvulkan.1.dylib", "libMoltenVK.dylib", "@executable_path/../Frameworks/libMoltenVK.dylib"})
#else
    for (const char* name : {"libvulkan.so.1", "libvulkan.so"})
#endif
        if (void* lib = dlopen(name, RTLD_NOW | RTLD_LOCAL)) return lib;
    return nullptr;
}
static void* symbol(void* lib, const char* name) { return dlsym(lib, name); }
#endif

#define VK_FUNCTIONS(X)                                                                                         \
    X(vkEnumeratePhysicalDevices) X(vkGetPhysicalDeviceProperties) X(vkGetPhysicalDeviceQueueFamilyProperties) \
    X(vkGetPhysicalDeviceMemoryProperties) X(vkCreateDevice) X(vkGetDeviceQueue) X(vkCreateImage)              \
    X(vkGetImageMemoryRequirements) X(vkAllocateMemory) X(vkBindImageMemory) X(vkCreateImageView)               \
    X(vkCreateRenderPass) X(vkCreateFramebuffer) X(vkCreateCommandPool) X(vkAllocateCommandBuffers)             \
    X(vkBeginCommandBuffer) X(vkCmdBeginRenderPass) X(vkCmdClearAttachments) X(vkCmdEndRenderPass)              \
    X(vkCmdCopyImageToBuffer) X(vkCreateBuffer) X(vkGetBufferMemoryRequirements) X(vkBindBufferMemory)          \
    X(vkMapMemory) X(vkEndCommandBuffer) X(vkQueueSubmit) X(vkQueueWaitIdle) X(vkDestroyDevice)                 \
    X(vkDestroyInstance) X(vkDeviceWaitIdle)
#define DECLARE(name) static PFN_##name name;
static PFN_vkGetInstanceProcAddr vkGetInstanceProcAddr;
static PFN_vkCreateInstance vkCreateInstance;
VK_FUNCTIONS(DECLARE)

static void check(VkResult result, const char* what) {
    if (result != VK_SUCCESS)
        throw std::runtime_error(std::string(what) + " failed: VkResult " + std::to_string(static_cast<int>(result)));
}

struct Rect { int x, y, w, h; float r, g, b; };

// A toy simulation with the properties the contract asks of the real one: fixed ticks, and the same seed and
// tick count always give the same state. One ore every 30 ticks; an item enters the belt every 16 ticks and
// reaches the machine 8 tiles later.
struct Sim {
    uint64_t state;
    uint64_t ticks = 0;
    int mined = 0;
    int delivered = 0;
    explicit Sim(uint64_t seed) : state(seed * 0x9E3779B97F4A7C15ull + 1) {}
    void step() {
        state = state * 6364136223846793005ull + 1442695040888963407ull;
        ++ticks;
        if (ticks % 30 == 0) ++mined;
        if (ticks > 128 && ticks % 16 == 0) ++delivered;
    }
    uint64_t hash() const { return state ^ (ticks << 32) ^ (static_cast<uint64_t>(mined) << 16) ^ static_cast<uint64_t>(delivered); }
};

// The picture: a grid of ground tiles, an ore patch, a conveyor line and two machines. Rectangles only, so no
// shader is needed: vkCmdClearAttachments fills each one inside the render pass. `demo` adds what the toy
// simulation produced: items moving on the belt and a bar that grows with the deliveries.
static std::vector<Rect> scene(int width, int height, const Sim* sim = nullptr) {
    std::vector<Rect> rects;
    const int tile = 32;
    for (int ty = 0; ty * tile < height; ++ty)
        for (int tx = 0; tx * tile < width; ++tx) {
            const bool dark = (tx + ty) % 2 == 0;
            rects.push_back({tx * tile, ty * tile, tile, tile, dark ? 0.16f : 0.19f, dark ? 0.21f : 0.24f, dark ? 0.17f : 0.20f});
        }
    for (int i = 0; i < 9; ++i) rects.push_back({64 + (i % 3) * tile + 4, 96 + (i / 3) * tile + 4, tile - 8, tile - 8, 0.55f, 0.42f, 0.30f});
    const int shift = sim ? static_cast<int>((sim->ticks * 2) % 32) : 0;
    for (int i = 0; i < 8; ++i) {
        rects.push_back({192 + i * tile, 128, tile, tile, 0.30f, 0.30f, 0.33f});
        const bool on_belt = !sim || sim->ticks >= static_cast<uint64_t>(16 * (i + 1));
        if (on_belt && 192 + i * tile + 10 + shift < 448) rects.push_back({192 + i * tile + 10 + shift, 138, 12, 12, 0.85f, 0.60f, 0.25f});
    }
    rects.push_back({160, 120, 40, 48, 0.25f, 0.45f, 0.70f});
    rects.push_back({448, 112, 64, 64, 0.70f, 0.30f, 0.25f});
    const bool working = !sim || sim->delivered > 0;
    rects.push_back({460, 124, 40, 40, working ? 0.95f : 0.35f, working ? 0.75f : 0.30f, 0.30f});
    if (sim) {  // two bars at the bottom: ore mined (brown) and items delivered (yellow)
        rects.push_back({16, height - 40, std::min(width - 32, sim->mined * 3), 10, 0.55f, 0.42f, 0.30f});
        rects.push_back({16, height - 24, std::min(width - 32, sim->delivered * 3), 10, 0.95f, 0.75f, 0.30f});
    }
    return rects;
}

static int render(const std::string& out, uint32_t width, uint32_t height, const Sim* sim = nullptr) {
    void* lib = open_vulkan();
    if (!lib) throw std::runtime_error("no Vulkan library found");
    vkGetInstanceProcAddr = reinterpret_cast<PFN_vkGetInstanceProcAddr>(symbol(lib, "vkGetInstanceProcAddr"));
    vkCreateInstance = reinterpret_cast<PFN_vkCreateInstance>(vkGetInstanceProcAddr(nullptr, "vkCreateInstance"));

    VkApplicationInfo app{VK_STRUCTURE_TYPE_APPLICATION_INFO};
    app.pApplicationName = "adw-test3-spike";
    app.apiVersion = VK_API_VERSION_1_1;
    VkInstanceCreateInfo instance_info{VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO};
    instance_info.pApplicationInfo = &app;
    std::vector<const char*> instance_extensions;
#if defined(__APPLE__)
    instance_extensions.push_back("VK_KHR_portability_enumeration");
    instance_info.flags |= 0x00000001;  // VK_INSTANCE_CREATE_ENUMERATE_PORTABILITY_BIT_KHR (MoltenVK behind the loader)
#endif
    instance_info.enabledExtensionCount = static_cast<uint32_t>(instance_extensions.size());
    instance_info.ppEnabledExtensionNames = instance_extensions.data();
    VkInstance instance{};
    check(vkCreateInstance(&instance_info, nullptr, &instance), "vkCreateInstance");
#define LOAD(name) name = reinterpret_cast<PFN_##name>(vkGetInstanceProcAddr(instance, #name)); \
    if (!name) throw std::runtime_error("missing " #name);
    VK_FUNCTIONS(LOAD)

    uint32_t count = 0;
    check(vkEnumeratePhysicalDevices(instance, &count, nullptr), "vkEnumeratePhysicalDevices");
    if (count == 0) throw std::runtime_error("no Vulkan device");
    std::vector<VkPhysicalDevice> devices(count);
    check(vkEnumeratePhysicalDevices(instance, &count, devices.data()), "vkEnumeratePhysicalDevices");
    VkPhysicalDevice gpu = devices[0];
    VkPhysicalDeviceProperties props{};
    vkGetPhysicalDeviceProperties(gpu, &props);
    std::printf("device: %s (Vulkan %u.%u.%u)\n", props.deviceName, VK_API_VERSION_MAJOR(props.apiVersion),
                VK_API_VERSION_MINOR(props.apiVersion), VK_API_VERSION_PATCH(props.apiVersion));

    uint32_t families = 0;
    vkGetPhysicalDeviceQueueFamilyProperties(gpu, &families, nullptr);
    std::vector<VkQueueFamilyProperties> family_props(families);
    vkGetPhysicalDeviceQueueFamilyProperties(gpu, &families, family_props.data());
    uint32_t family = 0;
    while (family < families && !(family_props[family].queueFlags & VK_QUEUE_GRAPHICS_BIT)) ++family;
    if (family == families) throw std::runtime_error("no graphics queue");
    const float priority = 1.0f;
    VkDeviceQueueCreateInfo queue_info{VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO};
    queue_info.queueFamilyIndex = family;
    queue_info.queueCount = 1;
    queue_info.pQueuePriorities = &priority;
    VkDeviceCreateInfo device_info{VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO};
    device_info.queueCreateInfoCount = 1;
    device_info.pQueueCreateInfos = &queue_info;
    VkDevice device{};
    check(vkCreateDevice(gpu, &device_info, nullptr, &device), "vkCreateDevice");
    VkQueue queue{};
    vkGetDeviceQueue(device, family, 0, &queue);

    VkPhysicalDeviceMemoryProperties memory{};
    vkGetPhysicalDeviceMemoryProperties(gpu, &memory);
    auto memory_type = [&](uint32_t bits, VkMemoryPropertyFlags wanted) {
        for (uint32_t i = 0; i < memory.memoryTypeCount; ++i)
            if ((bits & (1u << i)) && (memory.memoryTypes[i].propertyFlags & wanted) == wanted) return i;
        throw std::runtime_error("no suitable memory type");
    };

    const VkFormat format = VK_FORMAT_R8G8B8A8_UNORM;
    VkImageCreateInfo image_info{VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO};
    image_info.imageType = VK_IMAGE_TYPE_2D;
    image_info.format = format;
    image_info.extent = {width, height, 1};
    image_info.mipLevels = 1;
    image_info.arrayLayers = 1;
    image_info.samples = VK_SAMPLE_COUNT_1_BIT;
    image_info.tiling = VK_IMAGE_TILING_OPTIMAL;
    image_info.usage = VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT | VK_IMAGE_USAGE_TRANSFER_SRC_BIT;
    VkImage image{};
    check(vkCreateImage(device, &image_info, nullptr, &image), "vkCreateImage");
    VkMemoryRequirements image_req{};
    vkGetImageMemoryRequirements(device, image, &image_req);
    VkMemoryAllocateInfo image_alloc{VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};
    image_alloc.allocationSize = image_req.size;
    image_alloc.memoryTypeIndex = memory_type(image_req.memoryTypeBits, VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT);
    VkDeviceMemory image_memory{};
    check(vkAllocateMemory(device, &image_alloc, nullptr, &image_memory), "vkAllocateMemory(image)");
    check(vkBindImageMemory(device, image, image_memory, 0), "vkBindImageMemory");

    VkImageViewCreateInfo view_info{VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO};
    view_info.image = image;
    view_info.viewType = VK_IMAGE_VIEW_TYPE_2D;
    view_info.format = format;
    view_info.subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1};
    VkImageView view{};
    check(vkCreateImageView(device, &view_info, nullptr, &view), "vkCreateImageView");

    VkAttachmentDescription attachment{};
    attachment.format = format;
    attachment.samples = VK_SAMPLE_COUNT_1_BIT;
    attachment.loadOp = VK_ATTACHMENT_LOAD_OP_CLEAR;
    attachment.storeOp = VK_ATTACHMENT_STORE_OP_STORE;
    attachment.stencilLoadOp = VK_ATTACHMENT_LOAD_OP_DONT_CARE;
    attachment.stencilStoreOp = VK_ATTACHMENT_STORE_OP_DONT_CARE;
    attachment.initialLayout = VK_IMAGE_LAYOUT_UNDEFINED;
    attachment.finalLayout = VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL;
    VkAttachmentReference color_ref{0, VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL};
    VkSubpassDescription subpass{};
    subpass.pipelineBindPoint = VK_PIPELINE_BIND_POINT_GRAPHICS;
    subpass.colorAttachmentCount = 1;
    subpass.pColorAttachments = &color_ref;
    VkRenderPassCreateInfo pass_info{VK_STRUCTURE_TYPE_RENDER_PASS_CREATE_INFO};
    pass_info.attachmentCount = 1;
    pass_info.pAttachments = &attachment;
    pass_info.subpassCount = 1;
    pass_info.pSubpasses = &subpass;
    VkRenderPass pass{};
    check(vkCreateRenderPass(device, &pass_info, nullptr, &pass), "vkCreateRenderPass");

    VkFramebufferCreateInfo fb_info{VK_STRUCTURE_TYPE_FRAMEBUFFER_CREATE_INFO};
    fb_info.renderPass = pass;
    fb_info.attachmentCount = 1;
    fb_info.pAttachments = &view;
    fb_info.width = width;
    fb_info.height = height;
    fb_info.layers = 1;
    VkFramebuffer framebuffer{};
    check(vkCreateFramebuffer(device, &fb_info, nullptr, &framebuffer), "vkCreateFramebuffer");

    VkBufferCreateInfo buffer_info{VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO};
    buffer_info.size = static_cast<VkDeviceSize>(width) * height * 4;
    buffer_info.usage = VK_BUFFER_USAGE_TRANSFER_DST_BIT;
    VkBuffer buffer{};
    check(vkCreateBuffer(device, &buffer_info, nullptr, &buffer), "vkCreateBuffer");
    VkMemoryRequirements buffer_req{};
    vkGetBufferMemoryRequirements(device, buffer, &buffer_req);
    VkMemoryAllocateInfo buffer_alloc{VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};
    buffer_alloc.allocationSize = buffer_req.size;
    buffer_alloc.memoryTypeIndex = memory_type(buffer_req.memoryTypeBits,
                                               VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT);
    VkDeviceMemory buffer_memory{};
    check(vkAllocateMemory(device, &buffer_alloc, nullptr, &buffer_memory), "vkAllocateMemory(buffer)");
    check(vkBindBufferMemory(device, buffer, buffer_memory, 0), "vkBindBufferMemory");

    VkCommandPoolCreateInfo pool_info{VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO};
    pool_info.queueFamilyIndex = family;
    VkCommandPool pool{};
    check(vkCreateCommandPool(device, &pool_info, nullptr, &pool), "vkCreateCommandPool");
    VkCommandBufferAllocateInfo cmd_alloc{VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO};
    cmd_alloc.commandPool = pool;
    cmd_alloc.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
    cmd_alloc.commandBufferCount = 1;
    VkCommandBuffer cmd{};
    check(vkAllocateCommandBuffers(device, &cmd_alloc, &cmd), "vkAllocateCommandBuffers");

    VkCommandBufferBeginInfo begin{VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    check(vkBeginCommandBuffer(cmd, &begin), "vkBeginCommandBuffer");
    VkClearValue clear{};
    clear.color = {{0.08f, 0.09f, 0.10f, 1.0f}};
    VkRenderPassBeginInfo pass_begin{VK_STRUCTURE_TYPE_RENDER_PASS_BEGIN_INFO};
    pass_begin.renderPass = pass;
    pass_begin.framebuffer = framebuffer;
    pass_begin.renderArea = {{0, 0}, {width, height}};
    pass_begin.clearValueCount = 1;
    pass_begin.pClearValues = &clear;
    vkCmdBeginRenderPass(cmd, &pass_begin, VK_SUBPASS_CONTENTS_INLINE);
    for (const Rect& r : scene(static_cast<int>(width), static_cast<int>(height), sim)) {
        VkClearAttachment what{};
        what.aspectMask = VK_IMAGE_ASPECT_COLOR_BIT;
        what.clearValue.color = {{r.r, r.g, r.b, 1.0f}};
        const int w = std::min(r.w, static_cast<int>(width) - r.x), h = std::min(r.h, static_cast<int>(height) - r.y);
        if (w <= 0 || h <= 0) continue;
        VkClearRect where{{{r.x, r.y}, {static_cast<uint32_t>(w), static_cast<uint32_t>(h)}}, 0, 1};
        vkCmdClearAttachments(cmd, 1, &what, 1, &where);
    }
    vkCmdEndRenderPass(cmd);
    VkBufferImageCopy region{};
    region.imageSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1};
    region.imageExtent = {width, height, 1};
    vkCmdCopyImageToBuffer(cmd, image, VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL, buffer, 1, &region);
    check(vkEndCommandBuffer(cmd), "vkEndCommandBuffer");
    VkSubmitInfo submit{VK_STRUCTURE_TYPE_SUBMIT_INFO};
    submit.commandBufferCount = 1;
    submit.pCommandBuffers = &cmd;
    check(vkQueueSubmit(queue, 1, &submit, VK_NULL_HANDLE), "vkQueueSubmit");
    check(vkQueueWaitIdle(queue), "vkQueueWaitIdle");

    void* pixels = nullptr;
    check(vkMapMemory(device, buffer_memory, 0, VK_WHOLE_SIZE, 0, &pixels), "vkMapMemory");
    std::ofstream file(out, std::ios::binary);
    file << "P6\n" << width << " " << height << "\n255\n";
    const auto* rgba = static_cast<const unsigned char*>(pixels);
    for (uint32_t i = 0; i < width * height; ++i) file.write(reinterpret_cast<const char*>(rgba + i * 4), 3);
    file.close();
    std::printf("wrote %s (%ux%u)\n", out.c_str(), width, height);
    check(vkDeviceWaitIdle(device), "vkDeviceWaitIdle");
    vkDestroyDevice(device, nullptr);  // the spike leaves the per-object destroys to the device teardown checks off
    vkDestroyInstance(instance, nullptr);
    return 0;
}

static int window(int frames) {
    if (!glfwInit()) throw std::runtime_error("glfwInit failed");
    glfwWindowHint(GLFW_CLIENT_API, GLFW_NO_API);
    GLFWwindow* win = glfwCreateWindow(640, 360, "adw-test3-spike", nullptr, nullptr);
    if (!win) throw std::runtime_error("glfwCreateWindow failed");
    std::printf("window open, vulkan supported by glfw: %d\n", glfwVulkanSupported());
    for (int i = 0; i < frames && !glfwWindowShouldClose(win); ++i) glfwPollEvents();
    glfwDestroyWindow(win);
    glfwTerminate();
    return 0;
}

int main(int argc, char** argv) {
    try {
        const std::string mode = argc > 1 ? argv[1] : "";
        if (mode == "--render" && argc > 2)
            return render(argv[2], argc > 4 ? static_cast<uint32_t>(std::atoi(argv[3])) : 640,
                          argc > 4 ? static_cast<uint32_t>(std::atoi(argv[4])) : 360);
        if (mode == "--window") return window(argc > 2 ? std::atoi(argv[2]) : 30);
        if (mode == "--headless" || mode == "--screenshot") {
            uint64_t ticks = 0, seed = 1;
            uint32_t width = 640, height = 360;
            bool demo = false;
            std::string out;
            for (int i = 1; i < argc; ++i) {
                const std::string arg = argv[i];
                const char* value = i + 1 < argc ? argv[i + 1] : "0";
                if (arg == "--screenshot") out = value;
                else if (arg == "--ticks") ticks = std::strtoull(value, nullptr, 10);
                else if (arg == "--seed") seed = std::strtoull(value, nullptr, 10);
                else if (arg == "--width") width = static_cast<uint32_t>(std::atoi(value));
                else if (arg == "--height") height = static_cast<uint32_t>(std::atoi(value));
                else if (arg == "--demo") demo = true;
            }
            Sim sim(seed);
            for (uint64_t t = 0; t < ticks; ++t) sim.step();
            if (mode == "--screenshot") {
                if (out.empty()) throw std::runtime_error("--screenshot needs a file name");
                const int code = render(out, width, height, demo ? &sim : nullptr);
                if (code != 0) return code;
            }
            std::printf("ticks: %llu mined: %d delivered: %d\nstate-hash: %016llx\n", static_cast<unsigned long long>(sim.ticks),
                        sim.mined, sim.delivered, static_cast<unsigned long long>(sim.hash()));
            return 0;
        }
        std::puts("usage: check --render out.ppm [width height] | --window [frames] | --headless --ticks N --seed S | "
                  "--screenshot out.ppm --ticks N --seed S [--demo]");
        return 2;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "error: %s\n", error.what());
        return 1;
    }
}
